"""Read-only platform references for the warehouse-order tracking list."""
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
    return all(term in haystack for term in terms)


def read_purchases(path, heads, cancel=None):
    try:
        return external(path, heads, cancel, tracking=True), False
    except (sqlite3.Error, OSError, ValueError, KeyError, TypeError):
        return {}, True


def apply_receipt_progress(record, purchases):
    """Project a unique live binding for the current warehouse order."""
    numbers = {p['number'] for p in purchases if p['number'] and p['state'] == 'BOUND'
               and p['status'] != '已作废' and p.get('receipt_state') not in ('VOIDED', 'VOIDED_REVIEW')}
    if len(numbers) != 1:
        return None
    number, = numbers
    if not record['health'].get('receipt'):
        record.update(status=PENDING['receipt'], next='receipt', note='已关联翱象采购单 '+number)
    return number


def attach(path,db,records,cancel=None):
    if not records:return
    local_errors=[]
    try:registered=registrations(db,records,cancel)
    except (sqlite3.Error,ValueError,KeyError,TypeError):
        registered={};local_errors.append('聚水潭登记需核对')
    links,purchase_unavailable=read_purchases(path,records,cancel)
    if purchase_unavailable:local_errors.append('翱象关联读取待核')
    for head in records:
        checkpoint(cancel)
        tracking=head['platform_tracking'];number=head['number']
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
                        and p['number'] and (not linked or p['number']==linked)]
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
        tracking['detail']='\n'.join(dict.fromkeys(notes))
