"""Isolated Windows UI cases for duplicate, corrected and already-ordered invoices."""
from pathlib import Path
from decimal import Decimal
import openpyxl

from finance_payments_ui import Review


def reimport(w):
    w.stage='实付核对'
    w.prefix='更正'
    invoice=Path(w.selection[0])
    w.press(w.desk.nav['payment'])
    def invoices():
        page=w.desk.current
        if page.stage=='payment':
            b=page.layout_bridge.invoices
            if b.isEnabled() and b.isVisible() and page.table.isEnabled():
                return b
    w.press(w.wait(invoices,'付款环节批量导入',15))
    d=w.wait(lambda:w.view(Review),'重复导入付款',20)
    w.mark('相同付款无重复保存入口',not d.entries and not d.save.isEnabled()
           and all(i.get('duplicate') for i in d.items) and w.stage_count('payment')==w.n,
           states=[(i.get('duplicate'),i.get('issue')) for i in d.items],summary=d.scope.text())
    w.shot(d,'已确认相同财务单无需重办')
    w.press(d.cancel)
    w.wait(lambda:not w.view(Review),'退出相同付款')
    book=openpyxl.load_workbook(invoice)
    tab=book.active
    tab.cell(2,6).value=str(Decimal(tab.cell(2,6).value)+1)
    target=invoice.with_name('更正一张单价.xlsx')
    book.save(target)
    book.close()
    w.selection=[str(target)]
    w.press(w.wait(invoices,'导入更正版本',15))
    d=w.wait(lambda:w.view(Review),'核对更正版本',20)
    brief=[dict(online=i.get('online'),duplicate=i.get('duplicate'),issue=i.get('issue'),
                correcting=i.get('correcting'),impact=i.get('impacts')) for i in d.items]
    w.mark('更正一张，另一张沿用',len(d.entries)==1 and d.entries[0].get('correcting')
           and sum(bool(i.get('duplicate')) for i in d.items)==w.n-1,
           items=brief,scope=d.scope.text())
    w.shot(d,'更正差额和原采购')
    row=d.entries[0]
    if w.scenario=='correct-bound':
        w.mark('告知已关联的原采购单号及差异',row.get('hold') and 'PO-EXE-' in str(row['impacts']),
               hold=row.get('hold'),impact=row.get('impacts'))
    w.press(d.complete)
    w.press(d.save,decision=True)
    w.wait(lambda:w.stage_count('payment')==w.n+1,'实付新版本保存',30)
    w.wait(w.idle,'等待原作业刷新',25)
    w.pump(900)
    return row


def exercise(w):
    bound=w.scenario=='correct-bound'
    if bound:
        w.ax.hold=True
        w.authorize(w.n)
        w.wait(lambda:len(w.ax.state['receipts'])==w.n and w.idle(),'原PO已关联',55)
        # Binding seeds the local receipt records before the first scheduled
        # observation. Measure page traffic only after that round has finished.
        def observed():
            if w.idle():
                rows=w.manager.store.schedules()
                if len(rows)==w.n and all(x.get('last_state')=='IDLE' and x['enabled']
                                          and not x['terminal'] for x in rows):
                    return rows
        rows=w.wait(observed,'原PO首次后台同步完成，等待下一轮',55)
        starts=[t['key'] for t in w.result['platform_times'] if t['action']=='receipt.start']
        w.mark('付款更正前原采购仅各查一次，均未归档',
               len(starts)==w.n and set(starts)==set(w.ax.state['receipts']) and not w.stage_count('receipt'),
               starts=starts,next_sync=[x['next_at'] for x in rows])
    else:
        w.wait(lambda:w.bridge.next_scope.isEnabled() and '查看采购预览' in w.bridge.next_scope.text()
               and len(w.ax.state['records'])==w.n and w.idle(),'等待首批预览',45)
    def observations():
        return {key:((r.get('binding') or {}).get('orderId'),r['state'],r['basis']['number'],
                    r['intent']['totalAmount']) for key,r in w.ax.state['records'].items()}
    before=observations()
    row=reimport(w)
    if bound:
        w.mark('已关联更正保留原PO，未再次提交',before==observations() and len(w.ax.state['uploads'])==w.n,
               before=before,after=observations(),uploads=w.ax.state['uploads'],versions=w.stage_count('payment'))
    else:
        w.wait(lambda:len(w.ax.state['records'])>w.n,'未授权单按更正版本自动重建',28)
        w.wait(w.idle,'新预览完成',20)
        current=observations()
        ready={v[2]:v[3] for v in current.values() if v[1]=='RESERVED'}
        paid=Decimal(row['finance']['payable'])
        qty=Decimal(str(row['finance']['quantity']))
        expected=(paid/qty).quantize(Decimal('.01'),rounding='ROUND_HALF_UP')*qty
        updated=row['head']['number']
        w.mark('更正后仅一张新预览，无上传，按两位单价独立核算舍入差',
               len(ready)==w.n and len(current)==w.n+1 and not w.ax.state['uploads']
               and Decimal(str(ready[updated]))==expected
               and all(current[k][1]=='SUPERSEDED' if v[2]==updated else current[k]==v for k,v in before.items()),
               before=before,after=current,payable=str(paid),rounded=str(expected),rounding=str(expected-paid))
    w.shot(w.win,'付款更正后的原仓单')
    if bound:
        from receipt_progress_smoke import open_list, refresh, group, correct, export
        w.stage='收货核对'
        calls=len(w.result['platform_times'])
        page=open_list(w)
        data=refresh(w,page,'付款更正后原采购仍可见')
        expected=(17,34,'100%',0,0)
        w.mark('只提示更正仓的实付差异，两仓保留各自的真实平台入库量',
               len(data)==2 and correct(data['河北仓'],expected)
               and '付款待核' in data['河北仓']['收货状态']
               and correct(data['山东仓'],(12,24,'100%',0,0))
               and '待核' not in data['山东仓']['收货状态'],rows=data)
        group(w,page,'receipt_review',1)
        w.press(page.layout_bridge.detail.receipt_diff_btn)
        export(w,page,'更正待核',{'河北仓':expected})
        w.mark('仅查看与导出更正记录不触发平台查询、不登记实收',
               not w.stage_count('receipt') and calls==len(w.result['platform_times']) and before==observations(),
               new_calls=w.result['platform_times'][calls:])
