"""Synthetic file picker contents and transport timing for the isolated desktop exercise."""
from decimal import Decimal
from functools import wraps
import time

import openpyxl


def instrument(walk):
    observations=walk.result['platform_times']=[]
    def measure(service, function):
        @wraps(function)
        def noted(action,*args,**kwargs):
            key=kwargs.get('purchase_id') if service=='ax' else (args[0] or args[1]).get('online')
            row=dict(platform=service,action=action,key=key,start=time.time())
            observations.append(row)
            try:
                if action=='receipt.start' and key in getattr(walk.ax,'variants',{}):
                    from receipt_progress_smoke import intercept
                    reply=intercept(walk,key)
                elif action=='purchase.start' and walk.scenario=='export-cut':
                    from native_verification_smoke import observe
                    reply=observe(walk,key,kwargs,row,function)
                elif action=='purchase.start' and walk.scenario=='slow-ax':
                    if delayed_response(walk,key,kwargs,row) is _delayed:
                        reply=dict(walk.ax.state['records'][key])
                    else:
                        reply=function(action,*args,**kwargs)
                else:
                    reply=function(action,*args,**kwargs)
                if action=='purchase.submit' and walk.scenario in ('ux-short','ux-long','visual-desk'):
                    count=walk.ax.state['uploads'].count(key)
                    walk.ax.state['records'][key]['confirmedImportRequests']=reply['confirmedImportRequests']=count
                    walk.ax.persist(walk.ax.state['records'][key])
                if action=='purchase.submit' and walk.scenario=='export-cut':
                    number=walk.ax.state['uploads'].index(key)+1
                    task=f'GEI@SAAS-CHAIN-PLAN-QZC-SUPPLY-PURCHASE-ORDER-MULTI-UNIT-IMPORT-V2@261215120000@{number}'
                    record=walk.ax.state['records'][key]
                    record['taskId']=reply['taskId']=task
                    walk.ax.persist(record)
                if action in ('order.lookup','order.payment_detail') and reply.get('found'):
                    reply=original_response(walk,action,reply)
                if service=='jst' and walk.scenario=='visual-desk' and action=='order.import':
                    with walk.observer.finance:
                        if len(walk.jst.orders)==walk.n and not getattr(walk,'invoiced',None):
                            walk.jst.ship()
                            invoice(walk,walk.n)
                if service=='jst' and walk.scenario in ('order-restart','order-late'):
                    from daily_order_checks_smoke import after_transport
                    reply=after_transport(walk,action,key,reply)
                if action=='purchase.start' and reply.get('binding'):
                    validate_synthetic_match(walk,key,reply)
                    from receipt_progress_smoke import configure
                    configure(walk,key)
                    reply['binding']['method']='known_import_task_and_exact_native_rows'
                    walk.ax.persist(walk.ax.state['records'][key])
                if service=='ax' and walk.scenario in ('ux-long','ux-short','ux-stable','ux-drift','ux-split','visual-desk'):
                    from progress_smoke import simulated_wait
                    reply=simulated_wait(walk,action,key,reply,row)
                if isinstance(reply,dict):
                    row.update(state=reply.get('state'),task=reply.get('taskId'),
                               po=(reply.get('binding') or {}).get('orderId'))
                row['ok']=True
                return reply
            except Exception as e:
                row.update(ok=False,code=getattr(e,'code',type(e).__name__))
                raise
            finally:
                row['end']=time.time()
        return noted
    walk.ax.request=measure('ax',walk.ax.request)
    walk.jst.order=measure('jst',walk.jst.order)


def invoice(walk, count):
    current = getattr(walk,'invoiced',set())
    selected = [(k,r) for k,r in walk.jst.orders.items() if k not in current]
    if len(selected)!=count:
        raise AssertionError(('财务凭据范围',count,len(selected)))
    target=walk.root/f'隔离实付-{len(current)}-{count}.xlsx'
    book=openpyxl.Workbook()
    sheet=book.active
    sheet.append(['内部订单号','线上单号','供货仓','商品编码','数量','商品金额','运费'])
    total=Decimal(0)
    for index,(key,r) in enumerate(selected):
        wh=r['binding']['warehouse']
        code=r['binding']['shop'].split(wh)[0]
        expected=walk.orders[code+'|'+wh]
        originals={v['sku']:(Decimal(v['qty']),Decimal(v['amount'])) for v in r['items']}
        frozen=expected.get('lines') or {expected['sku']:dict(qty=expected['allocated'],amount=expected['amount'])}
        if originals!={s:(Decimal(v['qty']),Decimal(v['amount'])) for s,v in frozen.items()}:
            raise AssertionError(('分配与冻结明细不符',code,wh,len(originals),len(frozen)))
        for i,(sku,line) in enumerate(frozen.items()):
            qty,value=line['qty'],Decimal(line['amount'])
            if walk.scenario=='finance-100':
                if wh=='河北仓' and i>=95:
                    continue
                if wh=='山东仓':
                    if i==0:
                        qty,value=0,Decimal(0)
                    if i==1:
                        qty,value=7,Decimal('17.50')
            if walk.scenario=='finance-split' and index<2:
                qty,value=(None,value) if not index else (qty,None)
            if walk.scenario=='finance-scope' and index<3:
                value+=Decimal('1.00')
            sheet.append([r['internal'],key,wh,sku,qty,str(value) if value is not None else None,0])
            if value is not None:total+=value
        if walk.scenario=='finance-100' and wh=='山东仓':
            sheet.append([r['internal'],key,wh,'99000001',3,'9',0])
            total+=Decimal(9)
    book.save(target)
    book.close()
    walk.invoiced=current.union(k for k,_ in selected)
    walk.selection=[str(target)]
    return total


def original_response(walk,action,reply):
    import copy
    value=copy.deepcopy(reply)
    wh=value['binding']['warehouse']
    if walk.scenario=='identity':
        value.update(contact_ok=False,buyer_check='masked' if wh=='山东仓' else 'mismatch')
        for name in ('company','coid'):
            value['binding'].pop(name,None)
        lines=value['items']
        if wh=='河北仓':
            lines.pop()
            lines[0].update(price='3',amount=str(Decimal(lines[0]['qty'])*3))
        else:
            lines.append(dict(sku='99000009',qty='1',price='5',amount='5'))
        value.update(detail_count=len(lines),amount=str(sum(Decimal(v['amount']) for v in lines)))
    elif walk.scenario=='identity-reject':
        if wh=='河北仓':value.update(multiple=True,match_count=2)
        else:value['binding']['shop_id']='wrong-shop'
    elif walk.scenario in ('detail-lag','detail-retry') and wh=='河北仓' and action=='order.payment_detail':
        walk.delayed_queries=getattr(walk,'delayed_queries',0)+1
        if walk.delayed_queries==1 or walk.scenario=='detail-lag':
            value.update(items=[],detail_error='原单已关联，隔离模拟明细尚未返回')
    return value


def inspect_review(w,d,count,total):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    kind=w.scenario
    if kind not in ('finance-100','finance-split','finance-scope','identity','detail-lag'):
        w.mark('实配、实单与独立财务文件核对，仓缺不计付款',
               len(d.entries)==count and not d.complete.isChecked() and not d.save.isEnabled()
               and all(not r['finance']['differences'] for r in d.entries)
               and sum(Decimal(r['finance']['payable']) for r in d.entries)==total,
               orders=count,shown=len(d.entries),totals=d.totals.text(),scope=d.scope.text(),
               reasons=[r.get('issue') for r in d.items if r.get('issue')][:3])
        return
    w.shot(d,'财务凭据与差异')
    entries={r['head']['warehouse']:r for r in d.entries}
    facts=[dict(order=r['head']['number'],qty=r['finance']['quantity'],price=r['finance']['payable'],
                compare=r['finance']['compare_to'],issues=r['finance']['differences']) for r in d.entries]
    if kind=='finance-split':
        issues=[r['issue'] for r in d.items if r.get('issue')]
        w.mark('36张中数量空白、金额空白各1张单独待核',
               len(d.entries)==count-2 and len(issues)==2 and any('数量' in x for x in issues)
               and any('金额' in x for x in issues),issues=issues,scope=d.scope.text(),eligible=facts)
    elif kind=='finance-scope':
        w.press(d.complete)
        w.mark('切换筛选前原范围确认',d.save.isEnabled() and len(d.entries)==count,scope=d.scope.text())
        d.mode.setFocus()
        QTest.keyClick(d.mode,Qt.Key.Key_Down)
        QTest.keyClick(d.mode,Qt.Key.Key_Down)
        w.pump()
        w.mark('仅看3张差异，原确认失效',len(d.entries)==3 and not d.save.isEnabled()
               and len(d.chosen)==count and not d.complete.isChecked(),
               scope=d.scope.text(),summary=d.totals.text(),checked=len(d.chosen),current=[r['online'] for r in d.entries])
        w.shot(d,'仅保存差异三张')
    elif kind=='finance-100':
        h=entries['河北仓']
        s=entries['山东仓']
        changes=[v for r in (h,s) for f in r['finance']['differences'] for v in f['reasons']]
        w.mark('完整实付100款减少为95款，另一仓明确零、增量、调价、新增',
               len(d.entries)==2 and len(h['raw_rows'])==95 and len(h['finance']['differences'])==5
               and all(any(k in v for v in changes) for k in ('增量','明确填0','调价','新增商品'))
               and sum(Decimal(r['finance']['payable']) for r in d.entries)==total,
               facts=facts,changes=changes,summary=d.totals.text())
    elif kind=='identity':
        w.mark('隐号、买家变化、无企业字段时按原号回绑，实单与财务单差异分开',
               len(d.entries)==2 and all(r['finance']['differences'] for r in d.entries),facts=facts)
    else:
        w.mark('明细延迟仍可独立核对财务单',len(d.entries)==2 and len({r['finance']['compare_to'] for r in d.entries})==2,facts=facts)


def reject_identity(w):
    import sqlite3
    from contextlib import closing
    from jst_auto_order_ui import Orders
    d = w.wait(lambda:w.view(Orders),'原单身份校验',20)
    w.wait(lambda:not d.busy and d.buttons['submit'].isEnabled(),'等待可提交')
    w.press(d.buttons['submit'],decision=True)
    w.wait(lambda:not d.busy and len(w.jst.orders)==2 and not d.buttons['submit'].isEnabled(),'回查后禁止二次上传',30)
    w.pump(1200)
    w.shot(d,'多候选与店铺冲突')
    with closing(sqlite3.connect(w.path.resolve().as_uri()+'?mode=ro',uri=True)) as db:
        rows=db.execute('SELECT warehouse,stage,online,internal,reason FROM jst_auto_orders').fetchall()
    w.mark('同号多候选和店铺不符均不绑定',
           len(rows)==2 and not any(r[3] for r in rows) and not w.stage_count('payment') and not w.ax.state['uploads']
           and sum(1 for c in w.jst.calls if c[0]=='order.import')==2,actual=rows)
    d.reject()


def validate_synthetic_match(w,key,reply):
    from aoxiang_receipts import checked_json
    receipt=w.ax.state['receipts'][key]['manifest']
    saved=checked_json(receipt['file'],receipt['sha256'])
    rows=saved['rows']
    plan=reply['intent']
    def vector(items):
        return sorted((r['sku'],Decimal(str(r['quantity'])),Decimal(str(r['amount']))) for r in items)
    po=reply['binding']['orderId']
    if (not reply['taskId'] or saved['orderId']!=po or saved['purchaseId']!=key
            or any(r['orderId']!=po or r['store']!=plan['basis']['store'] for r in rows)
            or vector(rows)!=vector(plan['rows'])):
        raise ValueError('隔离回执与原导入不符')


def delayed_response(w,key,args,row):
    r=w.ax.state['records'][key]
    size=len(r['intent']['rows'])
    if size not in (193,251):
        return
    seen=w.result.setdefault('failure_injections',[])
    previous=sum(v['key']==key for v in seen)
    n=w.ax.state['uploads'].index(key)+1
    po=f'PO-EXE-{n:03d}'
    assert r['taskId']==args['expected_task_id'] and r['taskId']
    row.update(task=r['taskId'],candidate=r.get('candidateOrderId'),sku=size)
    if size==193 and previous>=1 or size==251 and previous>=2:
        assert r.get('candidateOrderId')==po
        r.pop('error',None)
        return
    error=({'code':'PURCHASE_VERIFY_TIMEOUT','message':'采购核对暂未完成'} if size==193 else
           {'code':'PURCHASE_RESPONSE_LOST','message':'Protocol error (Network.getResponseBody): '
            'No resource with given identifier found. Response body is not available for a response that was navigated away from'})
    r.update(candidateOrderId=po,error=error,sequence=r['sequence']+1)
    w.ax.persist(r)
    w.ax.calls.append(['purchase.start',key])
    seen.append(dict(key=key,task=r['taskId'],candidate=po,sku=size,qty=r['intent']['totalQuantity'],
                     amount=r['intent']['totalAmount'],fault=error,at=time.time()))
    # The service persists the candidate number before it returns this asynchronous failure.
    return _delayed


_delayed=object()


def verify_wait(w):
    from aoxiang_workflow_state import upload_totals
    def intermediate():
        for j in w.manager.store.list():
            if j['kind']!='upload':
                continue
            counts=upload_totals(j)[0]
            if counts['已关联采购']==11 and sum(bool(i.get('purchase_retry')) for i in j['items'])==1:
                return j
    j=w.wait(intermediate,'12张中11张已关联，1张按原号等待恢复',45)
    counts=upload_totals(j)[0]
    i=next(i for i in j['items'] if i.get('purchase_retry'))
    record=i['purchase_observation']
    faults=w.result['failure_injections']
    f=next(v for v in faults if v['sku']==251)
    values=set((v['sku'],int(Decimal(str(v['qty']))),str(Decimal(str(v['amount'])).quantize(Decimal('.01')))) for v in faults)
    w.mark('两张大单按原任务续核，其他10张无需等待',
           values=={(193,1379,'4582.32'),(251,2153,'6353.06')} and
           sum(counts.values())==12 and record['taskId']==f['task'] and
           record.get('candidateOrderId')==f['candidate'] and len(w.ax.state['uploads'])==12,
           summary=counts,remaining=record,retry=i['purchase_retry'],job=j['id'],
           action=w.bridge.next_scope.text(),label=w.desk.guidance.text())
    w.shot(w.win,'采购十一张已关联余一张续核')
