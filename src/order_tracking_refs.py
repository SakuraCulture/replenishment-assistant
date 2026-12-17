"""Read-only platform references for the warehouse-order tracking list."""
import json
import sqlite3

from analytics_identifiers import external,registrations
from lifecycle_stages import PENDING
from runtime_support import checkpoint


def payment_numbers(document):
    """Only the native payment sheet identifies JST's internal order number."""
    payload=document['payload']
    return list(dict.fromkeys(str(row['document_number']) for row in payload.get('raw_rows',payload['rows'])
                              if row.get('adapter')=='paid_order' and row.get('document_number')))


def matches(record,terms,fields=('day','store','name','warehouse','number')):
    tracking=record.get('platform_tracking',{})
    haystack=' '.join([*(str(record[k]) for k in fields),*tracking.get('jst_numbers',[]),
                       *tracking.get('ax_numbers',[]),*tracking.get('ax_history',[])]).lower()
    # A few digits of an arbitrary online id must not expand a store filter.
    references=tracking.get('jst_lookup', {})
    return all(term in haystack or term in references for term in terms)


def lookup_numbers(db, records, cancel=None):
    """Search-only references, never evidence for a binding, payment or a retry.

    Use only the immutable order/warehouse identity in this read projection.
    No workbook, address or goods data is copied. A lookup may find a former
    attempt. The active order and its eligibility still come from registrations.
    """
    from jst_auto_order_store import HISTORY, exists
    wanted = {(r['oid'], r['warehouse']) for r in records}
    ids = json.dumps(sorted({oid for oid, _ in wanted}))
    result = {}
    for table in ('jst_auto_orders', HISTORY):
        if not exists(db, table):
            continue
        sql = f"""SELECT oid,warehouse,online,internal,
                   CASE WHEN stage IN ('IMPORT_UNKNOWN','REVIEW','CANCELLED') AND proof IS NOT NULL
                        THEN json_extract(proof,'$.original_exception.internal') END
                  FROM {table} WHERE oid IN (SELECT value FROM json_each(?))"""
        for oid, wh, online, internal, observed in db.execute(sql, (ids,)):
            checkpoint(cancel)
            if (oid, wh) not in wanted:
                continue
            numbers = result.setdefault((oid, wh), {})
            prefix = '历史' if table == HISTORY else ''
            if online:
                numbers[str(online).lower()] = prefix+'线上单号'
            if internal:
                numbers[str(internal).lower()] = prefix+'内部单号'
            elif observed:
                numbers[str(observed).lower()] = prefix+'页面内部号（待核，未关联）'
    return result


def lookup_note(tracking, search):
    refs = tracking.get('jst_lookup', {})
    matches = [refs[n]+' '+n.upper() for n in dict.fromkeys(search.lower().split()) if n in refs]
    if matches:
        return '按聚水潭' + '、'.join(matches) + '找到本仓单。仅供定位，关联和实付请按原单核对。'
    return ''


def read_purchases(path, heads, cancel=None, *, progress=None):
    try:
        return external(path, heads, cancel, tracking=True,progress=progress), False
    except (sqlite3.Error, OSError, ValueError, KeyError, TypeError):
        return {}, True


def apply_receipt_progress(record, purchases):
    """Project a unique live binding for the current warehouse order."""
    from purchase_facts import active
    valid = active(purchases)
    if len(valid) != 1:
        return None
    number = valid[0]['number']
    if not record['health'].get('receipt'):
        record.update(status=PENDING['receipt'], next='receipt', note='已关联翱象采购单 '+number)
    return number


def attach(path,db,records,cancel=None):
    if not records:return
    local_errors=[]
    try:registered=registrations(db,records,cancel)
    except (sqlite3.Error,ValueError,KeyError,TypeError):
        registered={};local_errors.append('聚水潭登记需核对')
    try:lookups=lookup_numbers(db,records,cancel)
    except (sqlite3.Error,ValueError,KeyError,TypeError):
        lookups={};local_errors.append('聚水潭查单标识读取待核')
    from receipt_projection import enrich,with_anchors
    observed={}
    scope=with_anchors(db,records)
    links,purchase_unavailable=read_purchases(path,scope,cancel,progress=observed)
    enrich(db,scope,links,observed)
    if purchase_unavailable:local_errors.append('翱象关联读取待核')
    for head in records:
        checkpoint(cancel)
        tracking=head['platform_tracking'];number=head['number']
        refs=lookups.get((head.get('oid'),head.get('warehouse')))
        if refs:tracking['jst_lookup']=refs
        if number in registered:tracking.update(jst_numbers=[str(registered[number])],jst_source='本机登记')
        elif tracking['jst_numbers']:tracking['jst_source']='聚水潭原生付款表'
        else:tracking['jst_source']='未提供'
        # A superseded PO remains searchable. It must not describe the next
        # receipt or give a valid successor the old PO's void status.
        all_purchases=links.get(number,[])
        retired=[p for p in all_purchases if p['state']=='SUPERSEDED' and p['number']]
        purchases=[p for p in all_purchases if p['state']!='SUPERSEDED']
        tracking['ax_history']=list(dict.fromkeys(p['number'] for p in retired))
        tracking['void_numbers']=[p['number'] for p in purchases if p['number'] and
            (p['status']=='已作废' or p['receipt_state'] in ('VOIDED','VOIDED_REVIEW'))]
        tracking['ax_numbers']=list(dict.fromkeys(p['number'] for p in purchases if p['number']))
        retained=head.get('retained_receipt')
        if retained and retained['number'] not in tracking['ax_numbers']:
            tracking['ax_numbers'].append(retained['number'])
        tracking['await_binding']=any(not p['number'] for p in purchases)
        linked=apply_receipt_progress(head,purchases)
        tracking['linked_purchase']=bool(linked)
        # A schedule can outlive the PO it monitors. Only a verified binding
        # for this exact signed revision may select a receipt on its behalf.
        if any(p.get('purchase_id') for p in all_purchases):
            candidates=[p for p in purchases if p['state']=='BOUND' and p.get('purchase_id')
                        and p['number'] and p['number']==linked]
            tracking['receipt_binding']=({'purchase_id':candidates[0]['purchase_id'],
                                          'orderId':candidates[0]['number']}
                                         if len(candidates)==1 else None)
        tracking['purchase_unavailable']=purchase_unavailable
        statuses=[];notes=list(local_errors)
        notes.extend('历史采购 '+p['number']+' · '+p['status']+' · 已由新任务接续' for p in retired)
        receipt_observed_at = None
        for p in purchases:
            if not p['number']:continue
            status=p['status']
            observed_at = p.get('observed_at')
            if p['number'] == linked and receipt_observed_at is None and observed_at:
                receipt_observed_at = observed_at
            if p['receipt_state']=='VOIDED_REVIEW':statuses.append('作废后实收待核')
            elif status=='已作废' or p['receipt_state']=='VOIDED':statuses.append('已作废')
            elif p['receipt_state']=='NEEDS_REVIEW':statuses.append('实收待核')
            elif p['state']!='BOUND' or p['number']!=linked:statuses.append('关联待核')
            elif status=='已完成':statuses.append('已完成待同步')
            elif status == '部分入库':statuses.append('部分入库')
            else:statuses.append(PENDING['receipt'])
            if p['state']=='BOUND' and (p['payment_version'],p['payment_digest'])!=tracking['payment_basis']:
                if p['number']==linked:
                    tracking['purchase_basis_changed']=True
                notes.append(p['number']+' · 原采购对应的付款依据待核')
            notes.append(p['number']+' · '+status+(' · 观察 '+observed_at if observed_at else ''))
        if retained:
            state='原实收已归档 · 付款待核'
            if '已作废' in statuses:
                state+=' · 作废待核'
        elif tracking['receipt_saved']:
            if head['health'].get('receipt'):
                state='实收已归档'+(' · 作废待核' if '已作废' in statuses else '')
            else:state='实收待核'
        elif statuses:state='、'.join(dict.fromkeys(statuses))
        elif tracking['await_binding']:state='待绑定'
        else:state='收货记录待核' if local_errors else '未记录收货'
        tracking['receipt_status']=state
        tracking['receipt_partial'] = '部分入库' in statuses
        tracking['receipt_needs_review'] = (bool(retained) or '实收待核' in statuses or '作废后实收待核' in statuses or
                                           tracking['receipt_saved'] and not head['health'].get('receipt'))
        tracking['receipt_observed_at'] = receipt_observed_at
        if progress:=head.get('receipt_progress'):
            if linked and progress.get('po')==linked:
                tracking['receipt_owner']=progress.get('sync_owner')
                if progress.get('stale') and not tracking['receipt_saved']:
                    tracking['receipt_needs_review']=True
            if progress.get('group') and progress.get('po') and not tracking['ax_numbers']:
                tracking['ax_numbers']=[progress['po']]
            if progress['reason']:
                notes.append(progress['reason'])
        tracking['detail']='\n'.join(dict.fromkeys(notes))
